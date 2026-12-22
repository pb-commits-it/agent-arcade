"""Latest frame only, independently readable while an emulator action holds its lock."""

import json
import struct
import threading
import time


class LiveFrame:
    def __init__(self):
        self.game_id = None
        self.continuous = False
        self.lock = threading.Lock()
        self.version = 0
        self.packet = None

    def publish(self, png, *, seq, phase, game_frame):
        with self.lock:
            self.version += 1
            header = json.dumps(
                {
                    "frame_id": self.version,
                    "game_id": self.game_id,
                    "continuous": self.continuous,
                    "action_seq": seq,
                    "phase": phase,
                    "game_frame": game_frame,
                    "published_at": time.time(),
                },
                separators=(",", ":"),
            ).encode()
            self.packet = struct.pack("!I", len(header)) + header + png

    def latest(self):
        with self.lock:
            return self.version, self.packet
