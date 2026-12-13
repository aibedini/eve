import asyncio
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from panel import live_stream


class LiveStreamRelayTest(unittest.IsolatedAsyncioTestCase):
    async def test_ticket_is_single_use_and_stream_disconnect_releases_capacity(self):
        redis = Mock()
        ticket = live_stream.issue_ticket(redis, 7)
        key, claim = redis.set.call_args.args
        self.assertEqual(redis.set.call_args.kwargs['ex'], 15)
        self.assertEqual(key, live_stream.TICKET_PREFIX + ticket)
        relay_redis = Mock(getdel=AsyncMock(side_effect=[claim, None]))
        scope = {'type': 'http', 'method': 'GET', 'path': live_stream.STREAM_PATH,
                 'query_string': f'ticket={ticket}'.encode()}
        with (patch.object(live_stream, '_reader', relay_redis),
              patch.object(live_stream, '_revision', 9),
              patch.object(live_stream, '_last_read_at', time.monotonic()),
              patch.object(live_stream, '_changed', asyncio.Event())):
            receive = AsyncMock(return_value={'type': 'http.disconnect'})
            send = AsyncMock()
            await live_stream.application(scope, receive, send)
            self.assertEqual(send.call_args_list[0].args[0]['status'], 200)
            self.assertIn(b'event: hello\ndata: {"revision": 9}', send.call_args_list[1].args[0]['body'])
            self.assertEqual(live_stream._active, 0)
            send.reset_mock()
            await live_stream.application(scope, receive, send)
            self.assertEqual(send.call_args_list[0].args[0]['status'], 403)
