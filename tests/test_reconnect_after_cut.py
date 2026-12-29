"""What a command does when the game server cuts the connection (fake server, real sockets)."""

import json
import select
import socket
import struct
import threading
from unittest import mock

import pytest

from rcon import commands
from rcon.commands import ServerCtl
from rcon.connection import (
    HEADER_FORMAT,
    MAGIC_HEADER_VALUE,
    HLLBrokenConnectionError,
    HLLCommandError,
    HLLOutcomeUnknownError,
)
from rcon.types import ServerInfo

READ = "GetVoteKickEnabled"


class FakeGameServer:
    """Speaks RCONv2 without encryption, and cuts connections when told to.

    `plan` holds what to do with each next command: "reset" or "close" cut the
    connection instead of answering, "half" cuts it in the middle of the answer,
    "silent" doesn't answer and None does. `received` is every command that arrived,
    with the number of the connection it came in on.
    """

    def __init__(self):
        self.plan = []
        self.received = []
        self.status = 200
        self.connections = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            self.connections.append(sock)
            args = (sock, len(self.connections))
            threading.Thread(target=self._serve, args=args, daemon=True).start()

    def _serve(self, sock, number):
        header_len = struct.calcsize(HEADER_FORMAT)
        try:
            while header := sock.recv(header_len, socket.MSG_WAITALL):
                _, request_id, length = struct.unpack(HEADER_FORMAT, header)
                name = json.loads(sock.recv(length, socket.MSG_WAITALL))["name"]
                if name in ("ServerConnect", "Login"):
                    sock.sendall(self._answer(request_id, name, 200))
                    continue

                step = self.plan.pop(0) if self.plan else None
                self.received.append((name, number))
                answer = self._answer(request_id, name, self.status)
                if step is None:
                    sock.sendall(answer)
                elif step == "half":
                    sock.sendall(answer[: header_len + 10])
                    self._cut(sock, "close")
                elif step != "silent":
                    self._cut(sock, step)
        except OSError:
            pass

    @staticmethod
    def _answer(request_id, name, status):
        body = {
            "name": name,
            "version": 2,
            "statusCode": status,
            "statusMessage": "",
            "contentBody": "" if name == "ServerConnect" else '{"enable": true}',
        }
        body = json.dumps(body).encode()
        header = struct.pack(HEADER_FORMAT, MAGIC_HEADER_VALUE, request_id, len(body))
        return header + body

    @staticmethod
    def _cut(sock, how):
        if how == "reset":
            no_linger = struct.pack("ii", 1, 0)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, no_linger)
        sock.shutdown(socket.SHUT_RD)  # wakes up a thread that is still reading
        sock.close()

    def cut_idle(self, how):
        self._cut(self.connections[-1], how)

    def stop(self):
        try:
            self.listener.shutdown(socket.SHUT_RDWR)  # ends a waiting accept()
        except OSError:
            pass  # already stopped
        self.listener.close()
        for sock in self.connections:
            sock.close()


@pytest.fixture
def server():
    fake = FakeGameServer()
    yield fake
    fake.stop()


@pytest.fixture
def ctl(server, monkeypatch):
    monkeypatch.setattr(commands.time, "sleep", lambda _: None)
    info = ServerInfo(host="127.0.0.1", port=server.port, password="x")
    return ServerCtl(info, mock.Mock())


def client_socket(ctl):
    (conn,) = ctl.conns.values()
    return conn.sock


def cut_while_idle(server, ctl, how):
    """Use a connection once, then have the game server cut it before the next command."""
    ctl.get_votekick_enabled()
    server.received.clear()
    server.cut_idle(how)
    assert select.select([client_socket(ctl)], [], [], 5)[0], "the cut never arrived"


@pytest.mark.parametrize("how", ["reset", "close"])
def test_cut_before_the_command_then_a_read_uses_a_new_connection(server, ctl, how):
    cut_while_idle(server, ctl, how)

    assert ctl.get_votekick_enabled() is True
    assert server.received == [(READ, 2)]


@pytest.mark.parametrize("how", ["reset", "close"])
def test_cut_before_the_command_then_a_kick_is_sent_once(server, ctl, how):
    cut_while_idle(server, ctl, how)

    assert ctl.kick("some-id", "reason") is True
    assert server.received == [("KickPlayer", 2)]


@pytest.mark.parametrize("how", ["reset", "close", "half"])
def test_cut_after_a_read_was_sent_sends_it_again_on_a_new_connection(server, ctl, how):
    server.plan = [how]

    assert ctl.get_votekick_enabled() is True
    assert server.received == [(READ, 1), (READ, 2)]


@pytest.mark.parametrize("how", ["reset", "close", "half"])
@pytest.mark.parametrize(
    ("command", "call"),
    [
        ("KickPlayer", lambda ctl: ctl.kick("some-id", "reason")),
        ("TemporaryBanPlayer", lambda ctl: ctl.temp_ban("some-id", 2, "reason", "me")),
        ("MessagePlayer", lambda ctl: ctl.message_player("some-id", "hello")),
        ("ServerBroadcast", lambda ctl: ctl.set_broadcast("hello")),
    ],
)
def test_cut_after_a_change_was_sent_never_sends_it_again(
    server, ctl, how, command, call
):
    server.plan = [how]

    with pytest.raises(HLLOutcomeUnknownError, match="not known if it worked"):
        call(ctl)
    assert server.received == [(command, 1)]

    # and the next command doesn't get the dead connection
    assert ctl.get_votekick_enabled() is True
    assert server.received == [(command, 1), (READ, 2)]


def test_an_unknown_outcome_is_not_a_failed_command():
    """Automods repeat a punish or kick that raises HLLCommandFailedError."""
    assert not issubclass(HLLOutcomeUnknownError, commands.HLLCommandFailedError)


def test_no_answer_in_time_sends_a_read_again_but_not_a_kick(server, ctl):
    ctl.get_votekick_enabled()
    client_socket(ctl).settimeout(0.2)
    server.plan = ["silent"]
    assert ctl.get_votekick_enabled() is True
    assert server.received == [(READ, 1), (READ, 1), (READ, 2)]

    client_socket(ctl).settimeout(0.2)
    server.plan = ["silent"]
    with pytest.raises(HLLOutcomeUnknownError):
        ctl.kick("some-id", "reason")
    assert server.received[3:] == [("KickPlayer", 2)]


@pytest.mark.parametrize("retry", [0, 1])
def test_a_send_that_fails_drops_the_connection(server, ctl, retry):
    """The cut can arrive between the check of the connection and the send."""
    ctl.auto_retry = retry
    ctl.get_votekick_enabled()
    (conn,) = ctl.conns.values()
    with mock.patch.object(conn, "send", side_effect=BrokenPipeError):
        if retry:
            assert ctl.get_votekick_enabled() is True
        else:
            with pytest.raises(BrokenPipeError):
                ctl.get_votekick_enabled()
    assert conn not in ctl.conns.values()

    ctl.get_votekick_enabled()
    (conn,) = ctl.conns.values()
    sent = len(server.received)
    with (
        mock.patch.object(conn, "send", side_effect=BrokenPipeError),
        pytest.raises(HLLOutcomeUnknownError),
    ):
        ctl.kick("some-id", "reason")
    assert conn not in ctl.conns.values()
    assert len(server.received) == sent


def test_a_read_is_sent_again_only_once(server, ctl):
    server.plan = ["close", "close"]

    with pytest.raises(HLLBrokenConnectionError):
        ctl.get_votekick_enabled()
    assert server.received == [(READ, 1), (READ, 2)]
    assert ctl.conns == {}


def test_an_error_answer_is_not_a_cut(server, ctl):
    server.status = 500

    with pytest.raises(HLLCommandError):
        ctl.get_votekick_enabled()
    with pytest.raises(HLLCommandError):
        ctl.kick("some-id", "reason")
    assert server.received == [(READ, 1), ("KickPlayer", 1)]


def test_a_server_that_is_down_is_not_an_unknown_outcome(server, ctl):
    server.stop()

    with pytest.raises((HLLBrokenConnectionError, OSError)) as caught:
        ctl.kick("some-id", "reason")
    assert not isinstance(caught.value, HLLOutcomeUnknownError)
