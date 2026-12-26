"""A local CONNECT tunnel can close during TLS before websockets initializes its reader."""
import asyncio
from contextlib import suppress

import websockets
from websockets.asyncio.client import ClientConnection

from core.network.websocket import WSClient


async def test_tls_disconnect_before_connection_made_finishes_close_and_retries(monkeypatch):
    loop = asyncio.get_running_loop()
    errors, connections, hellos = [], [], []
    original_handler = loop.get_exception_handler()
    connect = websockets.connect

    async def tunnel(reader, writer):
        try:
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 200 Connection established\r\n\r\n')
            await writer.drain()
            hellos.append(await reader.readexactly(1))
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async with await asyncio.start_server(tunnel, '127.0.0.1', 0) as proxy:
        port = proxy.sockets[0].getsockname()[1]

        def local_connect(url, **kwargs):
            factory = kwargs.pop('create_connection', ClientConnection)

            def capture(*args, **options):
                connection = factory(*args, **options)
                connections.append(connection)
                return connection

            return connect(url, proxy=f'http://127.0.0.1:{port}', create_connection=capture, **kwargs)

        monkeypatch.setattr(websockets, 'connect', local_connect)
        client = WSClient('sample', None, None, ack_interaction=None, reconnect_interval=0,
                          max_reconnects=2, custom_url='wss://example.invalid/')
        loop.set_exception_handler(lambda _loop, context: errors.append(context))
        try:
            await asyncio.wait_for(client.connect(), 5)
            await asyncio.sleep(0)
            assert hellos == [b'\x16', b'\x16']
            assert len(connections) == 2
            assert not errors
            for connection in connections:
                await asyncio.wait_for(connection.wait_closed(), 1)
        finally:
            loop.set_exception_handler(original_handler)
            await client.close()


async def test_initialized_reader_delivers_data_and_closes_normally():
    from core.network.websocket import _GatewayConnection

    async def send(ws):
        await ws.send('ready')

    async with websockets.serve(send, '127.0.0.1', 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(f'ws://127.0.0.1:{port}', proxy=None, create_connection=_GatewayConnection) as ws:
            reader = ws.recv_messages
            assert await ws.recv() == 'ready'
            await asyncio.wait_for(ws.wait_closed(), 2)
            assert ws.recv_messages is reader and ws.close_code == 1000
