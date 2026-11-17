"""A device that connects with an older node is told to update itself.

The node can already replace its own binary; what was missing is the offer. The
tests pin the three parts of it: which binary belongs to a platform, whether a
version really is older, and that no offer is built when the server cannot make
one honestly (no binary, no version file, no URL).
"""

from pathlib import Path

from core.devices import nodeupdate
from core.devices.hub import offer_updates


def _roots(tmp_path: Path) -> Path:
    root = tmp_path / "bin"
    root.mkdir()
    (root / "grid-node-linux-amd64").write_bytes(b"binary" * 400)
    (root / "VERSION").write_text("0.4.0-go\n")
    return root


def test_a_platform_names_the_binary_we_serve():
    assert nodeupdate.target_for("linux amd64") == "grid-node-linux-amd64"
    assert nodeupdate.target_for("linux/arm64") == "grid-node-linux-arm64"
    assert nodeupdate.target_for("windows amd64") == "grid-node-windows-amd64.exe"
    assert nodeupdate.target_for("android arm64") == "grid-node-android-arm64"
    assert nodeupdate.target_for("plan9 mips") is None
    assert nodeupdate.target_for("") is None


def test_only_an_older_build_is_offered_an_update():
    assert nodeupdate.is_older("0.3.0-go", "0.4.0-go") is True
    assert nodeupdate.is_older("0.4.0-go", "0.4.0-go") is False
    # A server behind its device does not downgrade it, and an unreadable
    # version is not a reason to replace anything.
    assert nodeupdate.is_older("0.5.0-go", "0.4.0-go") is False
    assert nodeupdate.is_older("", "0.4.0-go") is False
    assert nodeupdate.is_older("0.3.0-go", "") is False


def test_the_offer_carries_the_url_and_the_digest(tmp_path):
    root = _roots(tmp_path)
    hello = {"node": "0.3.0-go", "platform": "linux amd64"}
    message = nodeupdate.update_message(hello, server="https://grid.example/", roots=[root])
    assert message == {
        "type": "update",
        "url": "https://grid.example/node/bin/grid-node-linux-amd64",
        "sha256": nodeupdate.sha256(root / "grid-node-linux-amd64"),
    }


def test_a_current_device_is_left_alone(tmp_path):
    root = _roots(tmp_path)
    hello = {"node": "0.4.0-go", "platform": "linux amd64"}
    assert nodeupdate.update_message(hello, server="https://grid.example", roots=[root]) is None


def test_no_offer_without_a_binary_a_version_or_a_url(tmp_path):
    root = _roots(tmp_path)
    hello = {"node": "0.3.0-go", "platform": "linux amd64"}
    assert nodeupdate.update_message(hello, server="", roots=[root]) is None
    assert nodeupdate.update_message(hello, server="https://grid.example", roots=[tmp_path / "elsewhere"]) is None
    (root / "VERSION").unlink()
    assert nodeupdate.update_message(hello, server="https://grid.example", roots=[root]) is None


def test_an_unknown_platform_gets_no_offer(tmp_path):
    root = _roots(tmp_path)
    hello = {"node": "0.3.0-go", "platform": "plan9 mips"}
    assert nodeupdate.update_message(hello, server="https://grid.example", roots=[root]) is None


def test_the_offer_can_always_be_turned_off():
    # A server that serves no builds simply does not set a source.
    offer_updates(None)
    assert nodeupdate.update_message({"node": "0.1.0", "platform": "linux amd64"},
                                     server="", roots=[]) is None


class _Tunnel:
    def __init__(self):
        self.sent = []

    async def send(self, channel, message):
        self.sent.append((channel, message))


def test_the_hub_sends_the_offer_on_connect():
    from core.devices import hub as hub_module

    tunnel = _Tunnel()
    offer_updates(lambda hello: {"type": "update", "url": "u", "sha256": "s"})
    try:
        import asyncio

        asyncio.run(hub_module._offer_update(tunnel, {"node": "0.1.0"}, "dev-1"))
    finally:
        offer_updates(None)
    assert tunnel.sent == [(hub_module.CTL, {"type": "update", "url": "u", "sha256": "s"})]


def test_a_broken_offer_costs_nothing():
    from core.devices import hub as hub_module

    tunnel = _Tunnel()
    offer_updates(lambda hello: (_ for _ in ()).throw(RuntimeError("boom")))
    try:
        import asyncio

        asyncio.run(hub_module._offer_update(tunnel, {"node": "0.1.0"}, "dev-1"))
    finally:
        offer_updates(None)
    assert tunnel.sent == []


def test_no_source_means_no_offer():
    from core.devices import hub as hub_module

    tunnel = _Tunnel()
    offer_updates(None)
    import asyncio

    asyncio.run(hub_module._offer_update(tunnel, {"node": "0.1.0"}, "dev-1"))
    assert tunnel.sent == []
