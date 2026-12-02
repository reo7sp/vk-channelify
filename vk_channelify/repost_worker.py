import asyncio
import time
from dataclasses import dataclass
from threading import Thread
from typing import Any

import requests
import structlog
import telegram
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from telegram.request import HTTPXRequest

from vk_channelify import metrics
from vk_channelify.models import Channel
from vk_channelify.models.disabled_channel import DisabledChannel
from vk_channelify.vk_errors import (
    VKAPIError,
    VKConnectionError,
    VKError,
    VKRequestError,
    VKTimeoutError,
    VKWallAccessDeniedError,
    VKWallIdentificationError,
)

logger = structlog.get_logger(__name__)


def run_worker(
    iteration_delay: int,
    vk_api_timeout_seconds: int,
    vk_wall_page_size: int,
    vk_service_code: str,
    telegram_api_timeout_seconds: int,
    telegram_token: str,
    db_session_maker: sessionmaker[Session],
) -> Thread:
    thread = Thread(
        target=run_worker_inside_thread,
        args=(
            iteration_delay,
            vk_api_timeout_seconds,
            vk_wall_page_size,
            vk_service_code,
            telegram_api_timeout_seconds,
            telegram_token,
            db_session_maker,
        ),
        daemon=True,
    )
    thread.start()
    return thread


def run_worker_inside_thread(
    iteration_delay: int,
    vk_api_timeout_seconds: int,
    vk_wall_page_size: int,
    vk_service_code: str,
    telegram_api_timeout_seconds: int,
    telegram_token: str,
    db_session_maker: sessionmaker[Session],
) -> None:
    while True:
        db = None
        start_time = time.monotonic()

        logger.info('Repost iteration started')
        metrics.repost_iterations_total.inc()

        try:
            db = db_session_maker()
            with metrics.repost_iteration_duration_seconds.time():
                asyncio.run(
                    run_worker_iteration(
                        vk_api_timeout_seconds=vk_api_timeout_seconds,
                        vk_wall_page_size=vk_wall_page_size,
                        vk_service_code=vk_service_code,
                        telegram_api_timeout_seconds=telegram_api_timeout_seconds,
                        telegram_token=telegram_token,
                        db=db,
                    )
                )
        except Exception:
            logger.exception('Repost iteration failed')
            metrics.repost_errors_total.labels(error_type='iteration_failed', channel_id='', vk_group_id='').inc()
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    logger.exception('Failed to close database session')

        logger.info(
            'Repost iteration finished',
            duration_seconds=round(time.monotonic() - start_time, 3),
        )

        time.sleep(iteration_delay)


async def run_worker_iteration(
    vk_api_timeout_seconds: int,
    vk_wall_page_size: int,
    vk_service_code: str,
    telegram_api_timeout_seconds: int,
    telegram_token: str,
    db: Session,
) -> None:
    telegram_request = HTTPXRequest(
        connect_timeout=telegram_api_timeout_seconds,
        write_timeout=telegram_api_timeout_seconds,
        read_timeout=telegram_api_timeout_seconds,
    )
    async with telegram.Bot(telegram_token, request=telegram_request) as bot:
        await run_worker_iteration_with_bot(
            vk_api_timeout_seconds=vk_api_timeout_seconds,
            vk_wall_page_size=vk_wall_page_size,
            vk_service_code=vk_service_code,
            bot=bot,
            db=db,
        )


async def run_worker_iteration_with_bot(
    vk_api_timeout_seconds: int,
    vk_wall_page_size: int,
    vk_service_code: str,
    bot: telegram.Bot,
    db: Session,
) -> None:
    active_count = db.scalar(select(func.count()).select_from(Channel))
    disabled_count = db.scalar(select(func.count()).select_from(DisabledChannel))

    metrics.active_channels_gauge.set(active_count)
    metrics.disabled_channels_gauge.set(disabled_count)

    vk_page_cache: dict[VKWallPageKey, VKWallPage | VKError] = {}

    for channel in db.scalars(select(Channel)):
        try:
            metrics_kwargs = {
                'channel_id': channel.channel_id,
                'vk_group_id': channel.vk_group_id,
            }

            posts = fetch_group_posts(
                channel.vk_group_id,
                channel.last_vk_post_id,
                vk_api_timeout_seconds,
                vk_wall_page_size,
                vk_service_code,
                vk_page_cache,
            )
            posts_sent = 0

            for p in sorted(posts, key=lambda p: p['id']):
                if p['id'] <= channel.last_vk_post_id:
                    continue
                if not is_passing_hashtag_filter(channel.hashtag_filter, p):
                    continue

                post_url = 'https://vk.ru/wall{}_{}'.format(p['owner_id'], p['id'])
                text = '{}\n\n{}'.format(post_url, p['text'])
                if len(text) > 4000:
                    text = text[0:4000] + '...'

                try:
                    await bot.send_message(channel.channel_id, text)
                    metrics.telegram_api_requests_total.labels(
                        method='send_message', status='success', **metrics_kwargs
                    ).inc()
                    posts_sent += 1
                    metrics.repost_posts_sent_total.labels(**metrics_kwargs).inc()
                except telegram.error.TelegramError as send_error:
                    metrics.telegram_api_requests_total.labels(
                        method='send_message', status='error', **metrics_kwargs
                    ).inc()
                    raise send_error

                try:
                    channel.last_vk_post_id = p['id']
                    db.commit()
                except:
                    db.rollback()
                    raise

            if posts_sent:
                logger.info(
                    'Posts sent',
                    count=posts_sent,
                    channel_id=channel.channel_id,
                    vk_group_id=channel.vk_group_id,
                )

        except telegram.error.BadRequest as e:
            if 'chat not found' in e.message.lower():
                logger.warning(
                    'Telegram chat not found',
                    error=str(e),
                    **metrics_kwargs,
                )
                metrics.repost_errors_total.labels(error_type='telegram_chat_not_found', **metrics_kwargs).inc()
                await disable_channel(channel, db, bot, reason='telegram_chat_not_found')
            else:
                metrics.repost_errors_total.labels(error_type='telegram_bad_request', **metrics_kwargs).inc()
                raise e

        except telegram.error.Forbidden as e:
            logger.warning(
                'Telegram channel forbidden',
                error=str(e),
                **metrics_kwargs,
            )
            metrics.repost_errors_total.labels(error_type='telegram_unauthorized', **metrics_kwargs).inc()
            await disable_channel(channel, db, bot, reason='telegram_channel_forbidden')

        except telegram.error.TimedOut as e:
            logger.warning('Telegram request timed out', error=str(e), **metrics_kwargs)
            metrics.repost_errors_total.labels(error_type='telegram_timeout', **metrics_kwargs).inc()

        except VKTimeoutError as e:
            logger.warning('VK request timed out', error=str(e), **metrics_kwargs)
            metrics.repost_errors_total.labels(error_type='vk_timeout', **metrics_kwargs).inc()

        except VKConnectionError as e:
            logger.warning('VK connection failed', error=str(e), **metrics_kwargs)
            metrics.repost_errors_total.labels(error_type='vk_connection_error', **metrics_kwargs).inc()

        except VKRequestError as e:
            logger.warning('VK request failed', error=str(e), **metrics_kwargs)
            metrics.repost_errors_total.labels(error_type='vk_request_error', **metrics_kwargs).inc()

        except VKWallIdentificationError as e:
            logger.warning('VK wall could not be identified', error=str(e), **metrics_kwargs)
            metrics.repost_errors_total.labels(error_type='vk_wall_unidentified', **metrics_kwargs).inc()

        except VKWallAccessDeniedError as e:
            logger.warning('VK wall unavailable', error=str(e), **metrics_kwargs)
            metrics.repost_errors_total.labels(error_type='vk_wall_access_denied', **metrics_kwargs).inc()
            await disable_channel(channel, db, bot, reason='vk_wall_unavailable')

        except VKAPIError as e:
            logger.warning('VK API error', error=str(e), **metrics_kwargs)
            metrics.repost_errors_total.labels(error_type='vk_api_error', **metrics_kwargs).inc()
            raise


@dataclass(frozen=True)
class VKWallPageKey:
    group: str
    offset: int


@dataclass
class VKWallPage:
    posts: list[dict[str, Any]]
    related_groups: list[dict[str, Any]]


def fetch_group_posts(
    group: str,
    last_post_id: int,
    vk_api_timeout_seconds: int,
    vk_wall_page_size: int,
    vk_service_code: str,
    vk_page_cache: dict[VKWallPageKey, VKWallPage | VKError],
) -> list[dict[str, Any]]:
    group_id = extract_group_id_if_has(group)
    # Use the numeric ID for club/public addresses. When None, send the address as domain.
    request_owner_id: int | None = -int(group_id) if group_id is not None else None
    # Filter returned posts by the wall owner's ID. Resolve it from the response if still unknown.
    owner_id: int | None = request_owner_id
    if group.lower().startswith('id') and group[2:].isascii() and group[2:].isdigit():
        owner_id = int(group[2:])

    posts: dict[int, dict[str, Any]] = {}
    offset = 0

    while True:
        page_key = VKWallPageKey(group=group, offset=offset)

        if page_key not in vk_page_cache:
            try:
                vk_page_cache[page_key] = _fetch_wall_page(
                    group, request_owner_id, offset, vk_service_code, vk_api_timeout_seconds, vk_wall_page_size
                )
            except VKError as error:
                vk_page_cache[page_key] = error

        page_entry = vk_page_cache[page_key]
        if isinstance(page_entry, VKError):
            raise page_entry
        wall = page_entry

        if owner_id is None:
            owner_id = next(
                (-int(g['id']) for g in wall.related_groups if g.get('screen_name', '').casefold() == group.casefold()),
                None,
            )
            if owner_id is None:
                raise VKWallIdentificationError(f'Cannot identify VK wall for {group}')

        own_posts = [p for p in wall.posts if p['owner_id'] == owner_id]
        posts.update((p['id'], p) for p in own_posts if p['id'] > last_post_id)
        # Without a saved position, keep the initial import to one page.
        if last_post_id == 0 or len(wall.posts) < vk_wall_page_size:
            return list(posts.values())
        # A pinned post can be older than the rest of the page.
        if any(p['id'] <= last_post_id and not p.get('is_pinned') for p in own_posts):
            return list(posts.values())
        offset += len(wall.posts)


def _fetch_wall_page(
    group: str,
    owner_id: int | None,
    offset: int,
    vk_service_code: str,
    vk_api_timeout_seconds: int,
    vk_wall_page_size: int,
) -> VKWallPage:
    time.sleep(0.35)

    params = {
        'count': vk_wall_page_size,
        'offset': offset,
        'extended': 1,
        'access_token': vk_service_code,
        'v': '5.131',
    }
    if owner_id is None:
        params['domain'] = group
    else:
        params['owner_id'] = owner_id

    try:
        r = requests.get('https://api.vk.ru/method/wall.get', params=params, timeout=vk_api_timeout_seconds)
        r.raise_for_status()
        j = r.json()
    except requests.RequestException as e:
        metrics.vk_api_requests_total.labels(method='wall.get', status='error', vk_group_id=group).inc()
        if isinstance(e, requests.Timeout):
            raise VKTimeoutError(str(e)) from e
        if isinstance(e, requests.ConnectionError):
            raise VKConnectionError(str(e)) from e
        raise VKRequestError(str(e)) from e

    if 'response' not in j:
        logger.error('VK API returned an error', response=j, vk_group_id=group)
        metrics.vk_api_requests_total.labels(method='wall.get', status='error', vk_group_id=group).inc()

        error_code = int(j['error']['error_code'])
        if error_code in [15, 18, 19, 100]:
            raise VKWallAccessDeniedError(error_code, j['error']['error_msg'], j['error']['request_params'])
        else:
            raise VKAPIError(error_code, j['error']['error_msg'], j['error']['request_params'])

    metrics.vk_api_requests_total.labels(method='wall.get', status='success', vk_group_id=group).inc()

    return VKWallPage(posts=j['response']['items'], related_groups=j['response'].get('groups', []))


def extract_group_id_if_has(group_name: str) -> str | None:
    domainless_group_prefixes = ['club', 'public']
    for prefix in domainless_group_prefixes:
        if group_name.startswith(prefix):
            group_id = group_name[len(prefix) :]
            if group_id.isdigit():
                return group_id

    return None


def is_passing_hashtag_filter(hashtag_filter: str | None, post: dict[str, Any]) -> bool:
    if hashtag_filter is None:
        return True

    return any(hashtag.strip() in post['text'] for hashtag in hashtag_filter.split(','))


async def disable_channel(channel: Channel, db: Session, bot: telegram.Bot, reason: str) -> None:
    metrics_kwargs = {
        'channel_id': channel.channel_id,
        'vk_group_id': channel.vk_group_id,
    }

    logger.warning('Disabling channel', reason=reason, **metrics_kwargs)
    metrics.channels_disabled_total.labels(**metrics_kwargs).inc()

    try:
        db.add(
            DisabledChannel(
                channel_id=channel.channel_id,
                vk_group_id=channel.vk_group_id,
                last_vk_post_id=channel.last_vk_post_id,
                owner_id=channel.owner_id,
                owner_username=channel.owner_username,
                hashtag_filter=channel.hashtag_filter,
            )
        )
        db.delete(channel)
        db.commit()
    except:
        db.rollback()
        raise

    try:
        await bot.send_message(channel.owner_id, f'Канал https://vk.ru/{channel.vk_group_id} отключен')
        await bot.send_message(channel.owner_id, 'Так как не удается отправить в него сообщение')
        await bot.send_message(channel.owner_id, f'ID канала {channel.channel_id}')
        await bot.send_message(channel.owner_id, 'Чтобы восстановить канал, вызовите команду /recover')
    except telegram.error.TelegramError:
        logger.warning(
            'Failed to notify channel owner',
            owner_id=channel.owner_id,
            owner_username=channel.owner_username,
            exc_info=True,
            **metrics_kwargs,
        )
