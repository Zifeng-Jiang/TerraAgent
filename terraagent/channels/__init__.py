"""Chat channels module with plugin architecture."""

from terraagent.channels.base import BaseChannel
from terraagent.channels.manager import ChannelManager

__all__ = ["BaseChannel", "ChannelManager"]
