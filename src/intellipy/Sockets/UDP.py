"""
Copyright (c) 2015-2016, Uday Agrawal, Adewole Oyalowo, Asaad Lab under MIT License. See full license and associated
project at < https://bitbucket.org/asaadneurolab/pymind/ > .

author: uagrawal, 4/21/16
"""

import logging
import socket

from intellipy.Sockets import Socket

log = logging.getLogger(__name__)


class UDP(Socket.Socket):
    """Methods to engage in UDP connection

    Parameters
    ----------
    portAddress: str
        Data port address

    portNumber: int
        Data port number

    timeout: float or None
        Seconds to wait in `receive` before raising `socket.timeout`. None
        (the default) blocks forever, as the original driver did.

    """

    def __init__(self, portAddress="0.0.0.0", portNumber=24005, timeout=None):
        super().__init__()
        # Create socket
        # AF_INET = Address and protocol family (internet)
        # SOCK_DGRAM = Socket type (UDP)
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        # Initialize portAddress (in this case serial port location)
        self.portAddress = portAddress

        # Port Number (specified in manual p29)
        self.portNumber = portNumber

        # Buffer Size (specified in manual p29)
        self.buffer_size = 2048

        #: Datagrams dropped because they did not come from the monitor.
        self.dropped = 0
        self._resolved = {}

        self.set_timeout(timeout)

    def set_timeout(self, timeout):
        """Bound how long `receive` blocks.

        Parameters
        ----------
        timeout: float or None
            Seconds to wait for a datagram, or None to block indefinitely.

        """
        self.timeout = timeout
        self.socket.settimeout(timeout)

    def bind(self):
        """Binds port to given address"""
        log.debug("binding UDP socket to %s:%s", self.portAddress, self.portNumber)
        self.socket.bind((self.portAddress, self.portNumber))

    def send(self, message):
        """Sends message

        Parameters
        ----------
        message: bytes
            message to send

        port: int
            port to send message

        IP: string
            IP address to send to

        """
        self.socket.sendto(message, (self.portAddress, self.portNumber))

    def receive(self):
        """Receives message

        Once `portAddress` names the monitor, datagrams from any other host are
        dropped: a second monitor or a stray sender on the segment must not be
        decoded as this monitor's data. While `portAddress` is a wildcard
        (``0.0.0.0``, waiting for a connect indication), everything is accepted.

        Returns
        -------
        udp_data: bytes
            received message

        """
        while True:
            udp_data, address = self.socket.recvfrom(self.buffer_size)
            expected = self._peer_address()
            if expected is None or address[0] == expected:
                return udp_data
            self.dropped += 1

    def _peer_address(self):
        """The monitor's IP address, or None while it is not known yet."""
        if self.portAddress in (None, "", "0.0.0.0"):
            return None
        if self.portAddress not in self._resolved:
            try:
                self._resolved[self.portAddress] = socket.gethostbyname(self.portAddress)
            except OSError:
                return None
        return self._resolved[self.portAddress]

    def close(self):
        """closes socket"""
        self.socket.close()
        log.debug("UDP socket closed")

    def __del__(self):
        """Terminates socket in case of faulty close"""
        self.close()


if __name__ == "__main__":
    pass
