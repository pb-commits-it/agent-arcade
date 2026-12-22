"""A game assignment is exclusive across active residents, not across visitors."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Resident:
    id: str
    name: str
    game_id: str
    state_key: str


class ResidentRegistry:
    def __init__(self, residents):
        self.residents = {}
        games = set()
        states = set()
        for resident in residents:
            if resident.id in self.residents:
                raise ValueError("Resident IDs must be unique.")
            if resident.game_id in games:
                raise ValueError("Each resident must play a different game.")
            if resident.state_key in states:
                raise ValueError("Residents cannot share a state directory.")
            self.residents[resident.id] = resident
            games.add(resident.game_id)
            states.add(resident.state_key)

    def public(self):
        return [
            {
                "id": r.id,
                "name": r.name,
                "game_id": r.game_id,
                "stream_url": "/api/live/" + r.id,
            }
            for r in self.residents.values()
        ]
