import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
import requests
import telegram
from hamcrest import assert_that, equal_to, has_length, is_, none

from vk_channelify.repost_worker import (
    disable_channel,
    extract_group_id_if_has,
    fetch_group_posts,
    is_passing_hashtag_filter,
    run_worker_iteration,
    run_worker_iteration_with_bot,
)
from vk_channelify.vk_errors import (
    VKAPIError,
    VKConnectionError,
    VKError,
    VKRequestError,
    VKTimeoutError,
    VKWallAccessDeniedError,
    VKWallIdentificationError,
)


class TestRunWorkerIteration:
    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_sends_new_posts(self, mock_metrics: Mock, mock_fetch: Mock) -> None:
        mock_bot = Mock()
        mock_bot.send_message = AsyncMock()
        mock_channel = Mock(channel_id='-100123456', vk_group_id='testgroup', last_vk_post_id=10, hashtag_filter=None)
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_fetch.return_value = [
            {'id': 11, 'owner_id': -123, 'text': 'New post 1'},
            {'id': 12, 'owner_id': -123, 'text': 'New post 2'},
        ]
        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=mock_bot, db=mock_db
            )
        )

        assert_that(mock_bot.send_message.call_count, equal_to(2))
        assert_that(mock_channel.last_vk_post_id, equal_to(12))

    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    def test_iteration_fetches_only_first_page_without_saved_cursor(self, mock_sleep: Mock, mock_get: Mock) -> None:
        bot = Mock(send_message=AsyncMock())
        channel = Mock(channel_id='-100123456', vk_group_id='public123', last_vk_post_id=0, hashtag_filter=None)
        db = Mock()
        db.scalar.side_effect = [1, 0]
        db.scalars.return_value = [channel]
        items = [{'id': post_id, 'owner_id': -123, 'text': 'Post'} for post_id in range(100, 95, -1)]
        response = Mock()
        response.json.return_value = {'response': {'count': 100, 'items': items}}
        mock_get.side_effect = [response]

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=45, vk_wall_page_size=5, vk_service_code='vk_token', bot=bot, db=db
            )
        )

        mock_get.assert_called_once()
        assert mock_get.call_args.kwargs['params']['offset'] == 0
        assert mock_get.call_args.kwargs['params']['count'] == 5
        assert mock_get.call_args.kwargs['timeout'] == 45
        assert [call.args for call in bot.send_message.await_args_list] == [
            (channel.channel_id, f'https://vk.ru/wall-123_{post_id}\n\nPost') for post_id in range(96, 101)
        ]
        assert channel.last_vk_post_id == 100
        assert db.commit.call_count == 5

    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    def test_iteration_shares_wall_pages_across_channels(self, mock_sleep: Mock, mock_get: Mock) -> None:
        new_channel = Mock(channel_id='-1001', vk_group_id='public123', last_vk_post_id=0, hashtag_filter='#news')
        existing_channel = Mock(channel_id='-1002', vk_group_id='public123', last_vk_post_id=8, hashtag_filter=None)
        bot = Mock(send_message=AsyncMock())
        db = Mock()
        db.scalar.side_effect = [2, 0]
        db.scalars.return_value = [new_channel, existing_channel]
        mock_get.side_effect = [
            Mock(
                json=Mock(
                    return_value={
                        'response': {
                            'items': [
                                {'id': post_id, 'owner_id': -123, 'text': '#news' if post_id in (9, 20) else 'Post'}
                                for post_id in post_ids
                            ]
                        }
                    }
                )
            )
            for post_ids in (range(20, 10, -1), range(10, 5, -1))
        ]

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=bot, db=db
            )
        )

        assert [call.kwargs['params']['offset'] for call in mock_get.call_args_list] == [0, 10]
        assert [call.args for call in bot.send_message.await_args_list] == [
            (new_channel.channel_id, 'https://vk.ru/wall-123_20\n\n#news'),
            (existing_channel.channel_id, 'https://vk.ru/wall-123_9\n\n#news'),
            *[(existing_channel.channel_id, f'https://vk.ru/wall-123_{post_id}\n\nPost') for post_id in range(10, 20)],
            (existing_channel.channel_id, 'https://vk.ru/wall-123_20\n\n#news'),
        ]
        assert new_channel.last_vk_post_id == existing_channel.last_vk_post_id == 20

    @patch('vk_channelify.repost_worker.requests.get', side_effect=requests.Timeout)
    @patch('vk_channelify.repost_worker.time.sleep')
    def test_iteration_retries_shared_timeout_on_next_iteration(self, mock_sleep: Mock, mock_get: Mock) -> None:
        channels = [
            Mock(channel_id='-1001', vk_group_id='public123', last_vk_post_id=10),
            Mock(channel_id='-1002', vk_group_id='public123', last_vk_post_id=15),
        ]
        bot = Mock(send_message=AsyncMock())
        db = Mock()
        db.scalar.side_effect = [2, 0, 2, 0]
        db.scalars.return_value = channels

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=bot, db=db
            )
        )
        mock_get.assert_called_once()
        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=bot, db=db
            )
        )

        assert mock_get.call_count == 2
        assert [channel.last_vk_post_id for channel in channels] == [10, 15]
        bot.send_message.assert_not_called()

    @pytest.mark.parametrize(
        'older_post_ids',
        [
            pytest.param(list(range(119, 111, -1)), id='full-page-with-older-posts'),
            pytest.param([], id='short-page-without-older-posts'),
        ],
    )
    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    def test_iteration_resumes_after_cursor_post_is_deleted(
        self, mock_sleep: Mock, mock_get: Mock, older_post_ids: list[int]
    ) -> None:
        bot = Mock(send_message=AsyncMock())
        channel = Mock(channel_id='-100123456', vk_group_id='public123', last_vk_post_id=120, hashtag_filter=None)
        db = Mock()
        db.scalar.side_effect = [1, 0]
        db.scalars.return_value = [channel]
        pages = [range(132, 122, -1), [122, 121, *older_post_ids]]
        responses = []
        for page in pages:
            items = [{'id': post_id, 'owner_id': -123, 'text': 'Post'} for post_id in page]
            responses.append(Mock(json=Mock(return_value={'response': {'items': items}})))
        mock_get.side_effect = responses

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=bot, db=db
            )
        )

        assert [call.kwargs['params']['offset'] for call in mock_get.call_args_list] == [0, 10]
        assert [call.args for call in bot.send_message.await_args_list] == [
            (channel.channel_id, f'https://vk.ru/wall-123_{post_id}\n\nPost') for post_id in range(121, 133)
        ]
        assert channel.last_vk_post_id == 132
        assert db.commit.call_count == 12

    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_skips_old_posts(self, mock_metrics: Mock, mock_fetch: Mock) -> None:
        mock_bot = Mock()
        mock_bot.send_message = AsyncMock()
        mock_channel = Mock(channel_id='-100123456', vk_group_id='testgroup', last_vk_post_id=10, hashtag_filter=None)
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_fetch.return_value = [{'id': 9, 'owner_id': -123, 'text': 'Old post'}]

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=mock_bot, db=mock_db
            )
        )

        mock_bot.send_message.assert_not_called()

    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.disable_channel')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_disables_channel_on_forbidden(
        self, mock_metrics: Mock, mock_disable: AsyncMock, mock_fetch: Mock
    ) -> None:
        mock_bot = Mock()
        mock_bot.send_message = AsyncMock(side_effect=telegram.error.Forbidden('Forbidden'))
        mock_channel = Mock(channel_id='-100123456', vk_group_id='testgroup', last_vk_post_id=10, hashtag_filter=None)
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_fetch.return_value = [{'id': 11, 'owner_id': -123, 'text': 'New post'}]

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=mock_bot, db=mock_db
            )
        )

        mock_disable.assert_awaited_once_with(
            mock_channel,
            mock_db,
            mock_bot,
            reason='telegram_channel_forbidden',
        )

    @pytest.mark.parametrize(
        ('error', 'error_type'),
        [
            (VKTimeoutError('VK timed out'), 'vk_timeout'),
            (VKConnectionError('Connection aborted'), 'vk_connection_error'),
            (VKRequestError('Request failed'), 'vk_request_error'),
            (VKWallIdentificationError('Cannot identify VK wall'), 'vk_wall_unidentified'),
        ],
    )
    @patch('vk_channelify.repost_worker.HTTPXRequest')
    @patch('vk_channelify.repost_worker.telegram.Bot')
    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_continues_after_vk_source_error(
        self,
        mock_metrics: Mock,
        mock_fetch: Mock,
        mock_bot_class: Mock,
        mock_request: Mock,
        error: Exception,
        error_type: str,
    ) -> None:
        mock_bot = Mock(send_message=AsyncMock())
        mock_bot_class.return_value.__aenter__ = AsyncMock(return_value=mock_bot)
        mock_bot_class.return_value.__aexit__ = AsyncMock(return_value=None)
        failed = Mock(channel_id='-100123456', vk_group_id='testgroup', last_vk_post_id=10, hashtag_filter=None)
        healthy = Mock(channel_id='-100234567', vk_group_id='othergroup', last_vk_post_id=10, hashtag_filter=None)
        mock_db = Mock()
        mock_db.scalar.side_effect = [2, 0]
        mock_db.scalars.return_value = iter([failed, healthy])
        mock_fetch.side_effect = [error, [{'id': 11, 'owner_id': -123, 'text': 'Post'}]]

        asyncio.run(
            run_worker_iteration(
                vk_api_timeout_seconds=30,
                vk_wall_page_size=10,
                vk_service_code='vk_token',
                telegram_api_timeout_seconds=7,
                telegram_token='telegram_token',
                db=mock_db,
            )
        )

        mock_request.assert_called_once_with(connect_timeout=7, write_timeout=7, read_timeout=7)
        mock_bot_class.assert_called_once_with('telegram_token', request=mock_request.return_value)
        mock_bot.send_message.assert_awaited_once_with(healthy.channel_id, 'https://vk.ru/wall-123_11\n\nPost')
        mock_db.commit.assert_called_once_with()
        assert failed.last_vk_post_id == 10
        assert healthy.last_vk_post_id == 11
        mock_metrics.repost_errors_total.labels.assert_called_once_with(
            error_type=error_type, channel_id=failed.channel_id, vk_group_id=failed.vk_group_id
        )
        mock_metrics.repost_errors_total.labels.return_value.inc.assert_called_once_with()

    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_records_telegram_timeout(self, mock_metrics: Mock, mock_fetch: Mock) -> None:
        mock_bot = Mock(send_message=AsyncMock(side_effect=telegram.error.TimedOut()))
        mock_channel = Mock(
            channel_id='-100123456',
            vk_group_id='testgroup',
            last_vk_post_id=10,
            hashtag_filter=None,
        )
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_fetch.return_value = [{'id': 11, 'owner_id': -123, 'text': 'Post'}]

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=mock_bot, db=mock_db
            )
        )

        mock_metrics.repost_errors_total.labels.assert_called_once_with(
            error_type='telegram_timeout',
            channel_id='-100123456',
            vk_group_id='testgroup',
        )

    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.disable_channel')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_disables_missing_chat(
        self, mock_metrics: Mock, mock_disable: AsyncMock, mock_fetch: Mock
    ) -> None:
        mock_bot = Mock(
            send_message=AsyncMock(side_effect=telegram.error.BadRequest('Chat not found')),
        )
        mock_channel = Mock(
            channel_id='-100123456',
            vk_group_id='testgroup',
            last_vk_post_id=10,
            hashtag_filter=None,
        )
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_fetch.return_value = [{'id': 11, 'owner_id': -123, 'text': 'Post'}]

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=mock_bot, db=mock_db
            )
        )

        mock_disable.assert_awaited_once_with(
            mock_channel,
            mock_db,
            mock_bot,
            reason='telegram_chat_not_found',
        )
        mock_metrics.repost_errors_total.labels.assert_called_once_with(
            error_type='telegram_chat_not_found',
            channel_id='-100123456',
            vk_group_id='testgroup',
        )

    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.disable_channel')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_disables_inaccessible_vk_wall(
        self, mock_metrics: Mock, mock_disable: AsyncMock, mock_fetch: Mock
    ) -> None:
        mock_bot = Mock()
        mock_channel = Mock(
            channel_id='-100123456',
            vk_group_id='testgroup',
            last_vk_post_id=10,
            hashtag_filter=None,
        )
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_fetch.side_effect = VKWallAccessDeniedError(15, 'Access denied', [])

        asyncio.run(
            run_worker_iteration_with_bot(
                vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=mock_bot, db=mock_db
            )
        )

        mock_disable.assert_awaited_once_with(
            mock_channel,
            mock_db,
            mock_bot,
            reason='vk_wall_unavailable',
        )
        mock_metrics.repost_errors_total.labels.assert_called_once_with(
            error_type='vk_wall_access_denied',
            channel_id='-100123456',
            vk_group_id='testgroup',
        )

    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_reraises_generic_vk_error(self, mock_metrics: Mock, mock_fetch: Mock) -> None:
        mock_channel = Mock(
            channel_id='-100123456',
            vk_group_id='testgroup',
            last_vk_post_id=10,
            hashtag_filter=None,
        )
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_fetch.side_effect = VKAPIError(5, 'Authorization failed', [])

        with pytest.raises(VKAPIError) as raised:
            asyncio.run(
                run_worker_iteration_with_bot(
                    vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='vk_token', bot=Mock(), db=mock_db
                )
            )

        assert_that(raised.value, is_(mock_fetch.side_effect))

        mock_metrics.repost_errors_total.labels.assert_called_once_with(
            error_type='vk_api_error',
            channel_id='-100123456',
            vk_group_id='testgroup',
        )

    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_reraises_generic_telegram_bad_request(self, mock_metrics: Mock, mock_fetch: Mock) -> None:
        mock_bot = Mock(
            send_message=AsyncMock(side_effect=telegram.error.BadRequest('Invalid message')),
        )
        mock_channel = Mock(
            channel_id='-100123456',
            vk_group_id='testgroup',
            last_vk_post_id=10,
            hashtag_filter=None,
        )
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_fetch.return_value = [{'id': 11, 'owner_id': -123, 'text': 'Post'}]

        with pytest.raises(telegram.error.BadRequest) as raised:
            asyncio.run(
                run_worker_iteration_with_bot(
                    vk_api_timeout_seconds=30,
                    vk_wall_page_size=10,
                    vk_service_code='vk_token',
                    bot=mock_bot,
                    db=mock_db,
                )
            )

        assert_that(raised.value, is_(mock_bot.send_message.side_effect))

        mock_metrics.repost_errors_total.labels.assert_called_once_with(
            error_type='telegram_bad_request',
            channel_id='-100123456',
            vk_group_id='testgroup',
        )

    @patch('vk_channelify.repost_worker.fetch_group_posts')
    @patch('vk_channelify.repost_worker.metrics')
    def test_iteration_rolls_back_post_position_on_commit_error(self, mock_metrics: Mock, mock_fetch: Mock) -> None:
        mock_bot = Mock(send_message=AsyncMock())
        mock_channel = Mock(
            channel_id='-100123456',
            vk_group_id='testgroup',
            last_vk_post_id=10,
            hashtag_filter=None,
        )
        mock_db = Mock()
        mock_db.scalar.side_effect = [1, 0]
        mock_db.scalars.return_value = iter([mock_channel])
        mock_db.commit.side_effect = RuntimeError('DB Error')
        mock_fetch.return_value = [{'id': 11, 'owner_id': -123, 'text': 'Post'}]

        with pytest.raises(RuntimeError, match='DB Error'):
            asyncio.run(
                run_worker_iteration_with_bot(
                    vk_api_timeout_seconds=30,
                    vk_wall_page_size=10,
                    vk_service_code='vk_token',
                    bot=mock_bot,
                    db=mock_db,
                )
            )

        mock_db.rollback.assert_called_once_with()


class TestFetchGroupPosts:
    @pytest.mark.parametrize('group', ['timuraatacks', 'TIMURAATACKS', 'club128731464', 'public128731464'])
    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    def test_foreign_wall_cannot_advance_cursor(self, mock_sleep: Mock, mock_get: Mock, group: str) -> None:
        own_post = {
            'id': 1748,
            'owner_id': -128731464,
            'text': 'New post',
            'copy_history': [{'id': 99999, 'owner_id': -53640458}],
        }
        mock_get.return_value.json.return_value = {
            'response': {
                'items': [own_post, {'id': 13017, 'owner_id': -53640458, 'text': 'Foreign post'}],
                'groups': [
                    {'id': 53640458, 'screen_name': 'atomnsk'},
                    {'id': 128731464, 'screen_name': 'timuraatacks'},
                ],
            }
        }
        posts = fetch_group_posts(group, 1744, 30, 10, 'test_token', {})
        assert posts == [own_post]
        bot = Mock(send_message=AsyncMock())
        channel = Mock(channel_id='-1001742321064', vk_group_id=group, last_vk_post_id=1744, hashtag_filter=None)
        db = Mock()
        db.scalar.side_effect = [1, 0]
        db.scalars.return_value = [channel]
        with patch('vk_channelify.repost_worker.fetch_group_posts', return_value=posts):
            asyncio.run(
                run_worker_iteration_with_bot(
                    vk_api_timeout_seconds=30, vk_wall_page_size=10, vk_service_code='test_token', bot=bot, db=db
                )
            )
        assert channel.last_vk_post_id == 1748
        bot.send_message.assert_awaited_once()

    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    def test_unknown_wall_fails_closed(self, mock_sleep: Mock, mock_get: Mock) -> None:
        mock_get.return_value.json.return_value = {
            'response': {
                'items': [{'id': 13017, 'owner_id': -53640458}],
                'groups': [{'id': 53640458, 'screen_name': 'atomnsk'}],
            }
        }
        with pytest.raises(VKWallIdentificationError, match='Cannot identify VK wall'):
            fetch_group_posts('timuraatacks', 0, 30, 10, 'test_token', {})

    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    def test_numeric_profile_filters_by_positive_owner_id(self, mock_sleep: Mock, mock_get: Mock) -> None:
        profile_post = {'id': 11, 'owner_id': 522473028}
        mock_get.return_value.json.return_value = {
            'response': {'items': [profile_post, {'id': 12, 'owner_id': -522473028}]},
        }

        assert fetch_group_posts('id522473028', 0, 30, 10, 'test_token', {}) == [profile_post]
        assert mock_get.call_args.kwargs['params']['domain'] == 'id522473028'

    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    def test_fetches_older_pages_past_old_pinned_post(self, mock_sleep: Mock, mock_get: Mock) -> None:
        mock_get.side_effect = [
            Mock(json=Mock(return_value={'response': {'items': items}}))
            for items in (
                [{'id': 1, 'owner_id': -123, 'is_pinned': 1}]
                + [{'id': post_id, 'owner_id': -123} for post_id in range(22, 13, -1)],
                [{'id': post_id, 'owner_id': -123} for post_id in range(14, 4, -1)],
            )
        ]

        posts = fetch_group_posts('public123', 10, 30, 10, 'test_token', {})

        assert sorted(post['id'] for post in posts) == list(range(11, 23))
        assert [call.kwargs['params']['offset'] for call in mock_get.call_args_list] == [0, 10]

    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    @patch('vk_channelify.repost_worker.metrics')
    def test_fetch_success(self, mock_metrics: Mock, mock_sleep: Mock, mock_get: Mock) -> None:
        mock_get.return_value.json.return_value = {
            'response': {
                'items': [{'id': 1, 'owner_id': -123, 'text': 'Post 1'}],
                'groups': [{'id': 123, 'screen_name': 'mygroup'}],
            }
        }

        posts = fetch_group_posts('mygroup', 0, 30, 10, 'test_token', {})

        assert_that(posts, has_length(1))
        assert_that(posts[0]['id'], equal_to(1))
        mock_get.assert_called_once()
        assert_that(mock_get.call_args.kwargs['timeout'], equal_to(30))
        mock_metrics.vk_api_requests_total.labels.assert_called_once_with(
            method='wall.get', status='success', vk_group_id='mygroup'
        )

    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    @patch('vk_channelify.repost_worker.metrics')
    def test_fetch_access_denied_error(self, mock_metrics: Mock, mock_sleep: Mock, mock_get: Mock) -> None:
        mock_get.return_value.json.return_value = {
            'error': {'error_code': 15, 'error_msg': 'Access denied', 'request_params': []}
        }

        with pytest.raises(VKWallAccessDeniedError):
            fetch_group_posts('mygroup', 0, 30, 10, 'test_token', {})

    @pytest.mark.parametrize(
        ('request_error', 'vk_error_type'),
        [
            (requests.Timeout('VK timed out'), VKTimeoutError),
            (requests.ConnectTimeout('Connect timed out'), VKTimeoutError),
            (requests.ConnectionError('Connection aborted'), VKConnectionError),
            (requests.RequestException('Request failed'), VKRequestError),
        ],
    )
    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    @patch('vk_channelify.repost_worker.metrics')
    def test_fetch_translates_request_error(
        self,
        mock_metrics: Mock,
        mock_sleep: Mock,
        mock_get: Mock,
        request_error: requests.RequestException,
        vk_error_type: type[VKRequestError],
    ) -> None:
        mock_get.side_effect = request_error

        with pytest.raises(VKError) as raised:
            fetch_group_posts('mygroup', 0, 30, 10, 'test_token', {})

        assert type(raised.value) is vk_error_type
        assert raised.value.__cause__ is request_error
        mock_metrics.vk_api_requests_total.labels.assert_called_once_with(
            method='wall.get', status='error', vk_group_id='mygroup'
        )
        mock_metrics.vk_api_requests_total.labels.return_value.inc.assert_called_once_with()

    @patch('vk_channelify.repost_worker.requests.get')
    @patch('vk_channelify.repost_worker.time.sleep')
    @patch('vk_channelify.repost_worker.metrics')
    def test_fetch_generic_api_error(self, mock_metrics: Mock, mock_sleep: Mock, mock_get: Mock) -> None:
        mock_get.return_value.json.return_value = {
            'error': {
                'error_code': 5,
                'error_msg': 'Authorization failed',
                'request_params': [],
            },
        }

        with pytest.raises(VKAPIError) as raised:
            fetch_group_posts('mygroup', 0, 30, 10, 'test_token', {})

        assert raised.value.code == 5
        assert raised.value.message == 'Authorization failed'
        assert raised.value.request_params == []
        mock_metrics.vk_api_requests_total.labels.assert_called_once_with(
            method='wall.get',
            status='error',
            vk_group_id='mygroup',
        )


class TestExtractGroupIdIfHas:
    def test_extract_club_id(self) -> None:
        assert_that(extract_group_id_if_has('club12345'), equal_to('12345'))

    def test_extract_public_id(self) -> None:
        assert_that(extract_group_id_if_has('public67890'), equal_to('67890'))

    def test_domain_name_returns_none(self) -> None:
        assert_that(extract_group_id_if_has('mygroup'), is_(none()))


class TestIsPassingHashtagFilter:
    def test_no_filter_always_passes(self) -> None:
        assert_that(is_passing_hashtag_filter(None, {'text': 'Any text'}), is_(True))

    def test_single_hashtag_match(self) -> None:
        assert_that(is_passing_hashtag_filter('#news', {'text': 'Post with #news'}), is_(True))

    def test_single_hashtag_no_match(self) -> None:
        assert_that(is_passing_hashtag_filter('#news', {'text': 'Post with #other'}), is_(False))

    def test_multiple_hashtags_match(self) -> None:
        assert_that(is_passing_hashtag_filter('#news, #update', {'text': 'Post with #update'}), is_(True))


class TestDisableChannel:
    @patch('vk_channelify.repost_worker.metrics')
    def test_disable_channel_success(self, mock_metrics: Mock) -> None:
        mock_channel = Mock(channel_id='-100123456', vk_group_id='testgroup')
        mock_db = Mock()
        mock_bot = Mock(send_message=AsyncMock())

        asyncio.run(disable_channel(mock_channel, mock_db, mock_bot, reason='test'))

        mock_db.add.assert_called_once()
        mock_db.delete.assert_called_once_with(mock_channel)
        mock_db.commit.assert_called_once()

    @patch('vk_channelify.repost_worker.metrics')
    def test_disable_channel_rollback_on_error(self, mock_metrics: Mock) -> None:
        mock_channel = Mock(channel_id='-100123456', vk_group_id='testgroup')
        mock_db = Mock()
        mock_db.commit.side_effect = RuntimeError('DB Error')

        with pytest.raises(RuntimeError):
            asyncio.run(disable_channel(mock_channel, mock_db, Mock(send_message=AsyncMock()), reason='test'))

        mock_db.rollback.assert_called_once()

    @patch('vk_channelify.repost_worker.metrics')
    def test_disable_channel_ignores_owner_notification_error(self, mock_metrics: Mock) -> None:
        mock_channel = Mock(
            channel_id='-100123456',
            vk_group_id='testgroup',
            owner_id='12345',
            owner_username='testuser',
        )
        mock_db = Mock()
        mock_bot = Mock(
            send_message=AsyncMock(side_effect=telegram.error.Forbidden('Forbidden')),
        )

        asyncio.run(disable_channel(mock_channel, mock_db, mock_bot, reason='test'))

        mock_db.commit.assert_called_once_with()
